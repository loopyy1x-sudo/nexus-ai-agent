"""Tests for the ``nexus.vision.scene`` pack (catalogue T25/T27/T28).

Real code paths only: registrar, typed input models, and the fail-closed
delegate handler. Each operation is L1 (registered, domain-ready) and refuses
honestly at execution until a vision kernel is composed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from nexus_ai_agent.creative.packs.manifest import load_manifest
from nexus_ai_agent.creative.packs.runtime import COMPOSITION_BY_PACKAGE_ID
from nexus_ai_agent.creative.packs.vision_scene import (
    OPERATION_DETECT_SHOT_BOUNDARIES,
    OPERATION_FIND_SUBJECT_MOMENT,
    OPERATION_TRACK_OBJECT,
    PACKAGE_ID,
    VISION_SCENE_OPERATIONS,
)
from nexus_ai_agent.creative.packs.vision_scene.operations import (
    CODE_REQUIRES_VISION_KERNEL,
    build_vision_scene_registry,
)
from nexus_ai_agent.creative.studio.models import CommandValidationError

PACKS_DIR = Path(__file__).parents[2] / "src" / "nexus_ai_agent" / "creative" / "packs"


def test_pack_is_composed_and_manifest_capability_matches_registry() -> None:
    assert COMPOSITION_BY_PACKAGE_ID[PACKAGE_ID].directory == "vision_scene"
    manifest = load_manifest(PACKS_DIR / "vision_scene" / "pack.manifest.json")
    assert manifest.package_id == PACKAGE_ID
    registry = build_vision_scene_registry()
    assert set(manifest.capabilities) <= set(registry.list_operations())


@pytest.mark.parametrize("operation_id", VISION_SCENE_OPERATIONS)
def test_each_operation_is_registered_and_domain_ready(operation_id: str) -> None:
    registry = build_vision_scene_registry()
    assert operation_id in registry.list_operations()
    spec = registry.get_spec(operation_id)
    assert spec.input_model.model_config.get("extra") == "forbid"
    assert spec.deterministic is True
    assert getattr(spec.handler, "__name__", "").startswith("handle_vision_")


@pytest.mark.parametrize("operation_id", VISION_SCENE_OPERATIONS)
def test_each_handler_fails_closed_without_a_kernel(operation_id: str) -> None:
    registry = build_vision_scene_registry()
    handler = registry.get_spec(operation_id).handler
    with pytest.raises(CommandValidationError, match=CODE_REQUIRES_VISION_KERNEL):
        handler(None, None)  # type: ignore[arg-type]


def test_expected_operation_ids() -> None:
    assert set(VISION_SCENE_OPERATIONS) == {
        OPERATION_DETECT_SHOT_BOUNDARIES,
        OPERATION_FIND_SUBJECT_MOMENT,
        OPERATION_TRACK_OBJECT,
    }
    assert len(VISION_SCENE_OPERATIONS) == 3


def test_input_models_forbid_extra_fields() -> None:
    registry = build_vision_scene_registry()
    for operation_id in VISION_SCENE_OPERATIONS:
        model = registry.get_spec(operation_id).input_model
        with pytest.raises(ValidationError):
            model(unexpected=1)  # type: ignore[call-arg]
