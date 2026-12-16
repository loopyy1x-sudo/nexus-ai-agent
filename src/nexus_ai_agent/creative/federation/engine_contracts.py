"""Typed execution contracts for the eight flagship NEF engines.

Wave 2 of the eight-engine reachability work: the queue payload a producer
writes and the worker handler reads is a *typed* structure, not a bag of
keys.  This module is the single closed set that answers three questions
the rest of the system must never answer by hand:

* which ``engine_id`` values exist (the flagship eight, exactly);
* which NEF operation each engine executes (the manifest's
  ``supported_operations[0]``, the one ``_NefAdapter.execute`` guards on);
* how a queue payload becomes one immutable
  :class:`~nexus_ai_agent.creative.federation.contracts.EngineExecutionRequest`.

The pack engines (``nagar.pack.*``) are deliberately absent: they execute
through the pack lane, not through this job.  ``hyperion`` is absent too —
it has a Studio verification port but no fleet adapter, so there is nothing
here for it to execute; the asymmetry is recorded, not papered over.

Nothing in this module imports the Studio bus, the queue, or a worker: it
is a contracts leaf.  The producer (API), the worker handler, and the
OperationSpec handlers all depend on it; it depends only on ``contracts``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from nexus_ai_agent.creative.federation.contracts import (
    ColorimetricProfile,
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineOutputClass,
    RationalMediaTimebase,
    canonical_digest,
    jsonable_value,
)

#: The flagship engine ids, in fleet order.  Exactly eight — a ninth entry
#: is a lie about what the fleet contains, and a removal means an engine
#: lost its adapter and the UI must stop advertising it.
FLAGSHIP_ENGINE_IDS: Final[tuple[str, ...]] = (
    "aethel",
    "titan",
    "atlas",
    "morpheus",
    "chronos",
    "omega",
    "veritas",
    "prometheus",
)

#: ``engine_id ->`` the NEF operation that engine executes.  Each value is
#: the manifest ``supported_operations[0]`` of the flagship adapter — the
#: exact string ``_NefAdapter.execute`` compares against, so a mismatch is
#: refused at the adapter, not silently reinterpreted here.
ENGINE_OPERATION: Final[dict[str, str]] = {
    "aethel": "nef.direct.shot_plan",
    "titan": "nef.direct.pass_compile",
    "atlas": "nef.visual.environment_render",
    "morpheus": "nef.visual.identity_lock",
    "chronos": "nef.temporal.continuity_check",
    "omega": "nef.audio.master",
    "veritas": "nef.verify.physics_audit",
    "prometheus": "nef.verify.governance_seal",
}

#: Reverse map (operation -> engine).  Built once; both directions are
#: closed, so ``unknown_engine`` and ``unknown_operation`` are the same
#: refusal seen from either side.
OPERATION_ENGINE: Final[dict[str, str]] = {op: eng for eng, op in ENGINE_OPERATION.items()}

#: ``engine_id ->`` the fleet manifest identity every claim carries
#: (``EngineExecutionResult.engine_id`` is the *manifest* id, while the
#: payload selects the short id).  This table is the only sanctioned
#: translation between the two spellings; the job test pins it against
#: ``build_engine_fleet()`` so it can never drift from the adapters.
FLEET_MANIFEST_ID: Final[dict[str, str]] = {
    "aethel": "nagar.aethel.director.v1",
    "titan": "nagar.titan.compiler.v1",
    "atlas": "nagar.atlas.environment.v1",
    "morpheus": "nagar.morpheus.identity.v1",
    "chronos": "nagar.chronos.continuity.v1",
    "omega": "nagar.omega.acoustics.v1",
    "veritas": "nagar.veritas.court.v1",
    "prometheus": "nagar.prometheus.governance.v1",
}


class UnknownEngineError(ValueError):
    """An ``engine_id`` outside :data:`FLAGSHIP_ENGINE_IDS` was presented."""


def engine_for_operation(operation_id: str) -> str:
    """Map a NEF operation id back to its engine, refusing anything else."""
    try:
        return OPERATION_ENGINE[operation_id]
    except KeyError:
        raise UnknownEngineError(f"unknown engine operation: {operation_id!r}") from None


def operation_for_engine(engine_id: str) -> str:
    """Map an engine id to the NEF operation it executes."""
    try:
        return ENGINE_OPERATION[engine_id]
    except KeyError:
        raise UnknownEngineError(f"unknown engine id: {engine_id!r}") from None


def manifest_id_for_engine(engine_id: str) -> str:
    """Map an engine id to the manifest identity its claims must carry."""
    try:
        return FLEET_MANIFEST_ID[engine_id]
    except KeyError:
        raise UnknownEngineError(f"unknown engine id: {engine_id!r}") from None


class EngineExecuteInput(BaseModel):
    """Typed queue/CommandBus input for one engine execution.

    ``extra="forbid"``: a typo'd key is a refusal at the boundary, never a
    parameter the engine never sees.  The model carries only what the
    *caller* may choose — identities, roots, and the engine's own
    parameter mapping.  Everything derived (execution id, parameter
    digest, timebase, color profile) is fixed by the handler so two
    callers with the same inputs cannot mint two different identities.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    engine: str = Field(description="One of FLAGSHIP_ENGINE_IDS.")
    #: The producer mints this per submission (the queue row's own key is
    #: the natural source).  Required because it *is* the execution's
    #: identity: ``execution_id``, the command id and the case id derive
    #: from it, so two deliveries of the same submission reproduce the
    #: same execution instead of minting a second one.
    idempotency_key: str = Field(min_length=1, max_length=256)
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Engine-specific parameters; validated by the engine's own _run.",
    )
    input_asset_paths: tuple[str, ...] = Field(default=())
    input_asset_digests: tuple[str, ...] = Field(default=())
    output_class: Literal["PROPOSAL", "PREVIEW", "EXECUTION"] = "EXECUTION"
    seed: int = Field(default=0, ge=0)
    deadline_ms: int = Field(default=30_000, ge=1, le=600_000)
    fencing_epoch: int = Field(default=1, ge=0)
    workspace_root: str | None = Field(
        default=None,
        description="Authorised workspace; None means the handler mints a temp root.",
    )
    keep_workspace: bool = False

    def resolved_engine(self) -> str:
        """Return the engine id, refusing an unknown one before any dispatch."""
        if self.engine not in ENGINE_OPERATION:
            raise UnknownEngineError(f"unknown engine id: {self.engine!r}")
        return self.engine

    def resolved_operation(self) -> str:
        """Return the NEF operation this input selects."""
        return operation_for_engine(self.resolved_engine())


@dataclass(frozen=True)
class EngineExecutionPlan:
    """Everything one handler execution needs, derived once.

    Built by :func:`plan_execution` so the handler, the OperationSpec
    handler, and the tests share one derivation: the request that reaches
    an adapter is a pure function of the typed input plus the job's
    identity, never of the caller's mood.
    """

    engine_id: str
    operation_id: str
    request: EngineExecutionRequest
    staging_root: str
    keep_workspace: bool
    #: Parameters as the engine will see them (JSONable, digest-stable).
    parameters: Mapping[str, Any] = field(compare=False)


def plan_execution(
    payload: EngineExecuteInput,
    *,
    project_id: str,
    execution_id: str | None = None,
    tenant_id: str = "tenant-nexus",
    base_revision_id: str = "rev-0001",
    idempotency_key: str | None = None,
    workspace_root: str | None = None,
) -> EngineExecutionPlan:
    """Derive one immutable :class:`EngineExecutionRequest` from typed input.

    Identity defaults to the payload's own :attr:`EngineExecuteInput.idempotency_key`:
    the execution id is ``exec-<key>``, so re-delivering the same submission
    reproduces the same execution instead of minting a second one.

    ``workspace_root`` (the handler's, when the payload did not carry one)
    wins over the payload's — the handler owns the directory lifecycle and
    must not be handed a root it did not create.  The authorised asset
    root and the staging directory are both inside that workspace, which
    is what makes the adapter's containment guard pass for legitimate
    inputs and fail for a path that escapes it.
    """
    engine = payload.resolved_engine()
    operation_id = payload.resolved_operation()

    key = payload.idempotency_key if idempotency_key is None else idempotency_key
    if execution_id is None:
        execution_id = f"exec-{key}"

    root = workspace_root if workspace_root is not None else payload.workspace_root
    if root is None:
        raise ValueError("plan_execution requires a workspace_root")
    # Both roots live inside the workspace: assets the caller may read,
    # staging the engine may write — never the other way round.
    asset_root = f"{root}/assets"
    staging_root = f"{root}/staging"

    # jsonable_value projects onto exact JSON types; for a Mapping input the
    # projection is a dict, which both parameter fields require (mypy cannot
    # see that narrowing through the object return type).
    parameters = cast("dict[str, Any]", jsonable_value(dict(payload.parameters)))
    request = EngineExecutionRequest(
        execution_id=execution_id,
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=operation_id,
        output_class=EngineOutputClass(payload.output_class),
        input_asset_paths=tuple(payload.input_asset_paths),
        input_asset_digests=tuple(payload.input_asset_digests),
        authorized_asset_root=asset_root,
        staging_output_dir=staging_root,
        parameters=parameters,
        parameters_digest=canonical_digest(parameters),
        timebase=RationalMediaTimebase(frame_rate_num=24),
        color_profile=ColorimetricProfile(),
        idempotency_key=key,
        fencing_epoch=payload.fencing_epoch,
        deadline_ms=payload.deadline_ms,
        seed=payload.seed,
    )
    return EngineExecutionPlan(
        engine_id=engine,
        operation_id=operation_id,
        request=request,
        staging_root=staging_root,
        keep_workspace=payload.keep_workspace,
        parameters=parameters,
    )


def result_summary(result: object) -> dict[str, Any]:
    """Project an ``EngineExecutionResult`` into the queue's result dialect.

    The projection is the contract's own :meth:`to_jcs_dict` — the same
    serialization the federation's JCS evidence uses — plus the candidate
    artifact's path so an independent verifier can re-measure the bytes
    while the workspace still holds them.  Field names and enum spellings
    therefore cannot drift between the claim and the sealed evidence.
    """
    if not isinstance(result, EngineExecutionResult):
        raise TypeError(f"not an EngineExecutionResult: {type(result).__name__}")
    summary: dict[str, Any] = result.to_jcs_dict()
    summary["candidate_artifact_path"] = result.candidate_artifact_path
    return summary


__all__ = [
    "ENGINE_OPERATION",
    "FLAGSHIP_ENGINE_IDS",
    "FLEET_MANIFEST_ID",
    "OPERATION_ENGINE",
    "EngineExecuteInput",
    "EngineExecutionPlan",
    "UnknownEngineError",
    "engine_for_operation",
    "manifest_id_for_engine",
    "operation_for_engine",
    "plan_execution",
    "result_summary",
]
