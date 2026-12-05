"""Tests for the ``nexus.vision.portrait`` pack (catalogue T19 background_blur).

These exercise real code paths: the registrar, the typed input model, and the
fail-closed delegate handler (no mocks). The operation is L1 (registered,
domain-ready); it refuses honestly at execution because no vision kernel is
composed — which is exactly the contract this pack declares.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from nexus_ai_agent.creative.packs.manifest import load_manifest
from nexus_ai_agent.creative.packs.runtime import COMPOSITION_BY_PACKAGE_ID
from nexus_ai_agent.creative.packs.vision_portrait import (
    OPERATION_BACKGROUND_BLUR,
    PACKAGE_ID,
    BackgroundBlurInput,
)
from nexus_ai_agent.creative.packs.vision_portrait.operations import (
    CODE_REQUIRES_VISION_KERNEL,
    build_vision_portrait_registry,
)
from nexus_ai_agent.creative.studio.models import CommandValidationError

PACKS_DIR = Path(__file__).parents[2] / "src" / "nexus_ai_agent" / "creative" / "packs"


def test_pack_is_composed_and_manifest_capability_matches_registry() -> None:
    assert COMPOSITION_BY_PACKAGE_ID[PACKAGE_ID].directory == "vision_portrait"
    manifest = load_manifest(PACKS_DIR / "vision_portrait" / "pack.manifest.json")
    assert manifest.package_id == PACKAGE_ID
    registry = build_vision_portrait_registry()
    assert set(manifest.capabilities) <= set(registry.list_operations())


def test_operation_is_registered_and_domain_ready() -> None:
    registry = build_vision_portrait_registry()
    assert OPERATION_BACKGROUND_BLUR in registry.list_operations()
    spec = registry.get_spec(OPERATION_BACKGROUND_BLUR)
    assert spec.input_model is BackgroundBlurInput
    assert spec.input_model.model_config.get("extra") == "forbid"
    assert spec.deterministic is True
    assert getattr(spec.handler, "__name__", "").startswith("handle_vision_")


def test_handler_fails_closed_without_a_kernel() -> None:
    registry = build_vision_portrait_registry()
    handler = registry.get_spec(OPERATION_BACKGROUND_BLUR).handler
    with pytest.raises(CommandValidationError, match=CODE_REQUIRES_VISION_KERNEL):
        handler(None, None)  # type: ignore[arg-type]


def test_input_model_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        BackgroundBlurInput(clip_id="c", subject_mask_id="m", unexpected=1)  # type: ignore[call-arg]
