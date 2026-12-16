"""The production capability registry: every builtin pack, admission gate bound.

:func:`nexus_ai_agent.creative.packs.runtime.build_runtime_registry` is the
*engine*: it composes every builtin pack but cannot bind the perception
admission gate, because the pack substrate may import only
``packs``/``studio``/``temporal`` (``docs/architecture/MODULE_MAP.md`` R31).

This module is the composition root that closes that gap. It sits outside the
restricted packages, imports the gate once, and hands it to the engine. Every
production caller (render lane, creative passport, truth projection, CLI) builds
its registry here, so a registry with an unbound gate is a *test* artefact and
never a runtime one.

It is also where the flagship fleet's ``federation.<engine>_execute``
capabilities are bound: the pack substrate may not import L4
``creative.federation`` (R31 — enforced by the packs boundary gate), so,
exactly like the perception gate, the registrar reaches the engine from
here, and the bare ``build_runtime_registry()`` stays a test artefact.
"""

from __future__ import annotations

from typing import Any

from nexus_ai_agent.creative.packs import runtime as packs_runtime
from nexus_ai_agent.creative.packs.registry import PackRegistry
from nexus_ai_agent.creative.studio.capabilities import CapabilityRegistry
from nexus_ai_agent.creative.verification.perception_gate import gate_perception

__all__ = ["build_production_pack_registry", "build_production_registry"]


def build_production_registry(
    *,
    tone_library: Any | None = None,
    compositions: Any | None = None,
) -> CapabilityRegistry:
    """Every builtin pack's operations, with the perception gate bound."""
    # Resolved through the module, not a bound name: the truth-gate mutation
    # probes patch `packs.runtime.build_runtime_registry` to prove the
    # projection is not self-certifying, and a copied reference would swallow
    # the mutation.
    registry = packs_runtime.build_runtime_registry(
        tone_library=tone_library,
        compositions=compositions,
        perception_gate=gate_perception,
    )
    # Eight-engine reachability: the flagship fleet executions are runtime
    # capabilities, but their registrar lives in L4 `creative.federation`,
    # which the pack substrate must not import (R31).  Bound here, beside
    # the gate — the composition root is the one place allowed to close
    # exactly this kind of gap.  Each call builds a fresh registry, so the
    # duplicate-operation refusal can never fire on a second call.
    from nexus_ai_agent.creative.federation.engine_operations import (
        register_engine_execute_operations,
    )

    register_engine_execute_operations(registry)
    return registry


def build_production_pack_registry(
    *,
    current_version: str | None = None,
    tone_library: Any | None = None,
    compositions: Any | None = None,
) -> PackRegistry:
    """The :class:`PackRegistry` over :func:`build_production_registry`."""
    return packs_runtime.build_pack_registry(
        current_version=current_version,
        tone_library=tone_library,
        compositions=compositions,
        perception_gate=gate_perception,
    )
