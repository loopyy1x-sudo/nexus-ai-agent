"""Tests for the ``nexus.vision.scene`` pack (catalogue T25/T27/T28).

Real code paths only: registrar, typed input models, and the fail-closed
delegate handler. Each operation is L1 (registered, domain-ready) and refuses
honestly at execution until a vision kernel is composed.
"""

from __future__ import annotations

import threading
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
    register_vision_scene_operations,
)
from nexus_ai_agent.creative.studio.capabilities import build_wave1_registry
from nexus_ai_agent.creative.studio.discovery import error_code_of
from nexus_ai_agent.creative.studio.models import (
    CommandValidationError,
    UnknownOperationError,
    VisionKernelRequiredError,
)

PACKS_DIR = Path(__file__).parents[2] / "src" / "nexus_ai_agent" / "creative" / "packs"
MANIFEST = PACKS_DIR / "vision_scene" / "pack.manifest.json"


def test_pack_is_composed_and_manifest_capabilities_equal_pack_operations() -> None:
    assert COMPOSITION_BY_PACKAGE_ID[PACKAGE_ID].directory == "vision_scene"
    manifest = load_manifest(MANIFEST)
    assert manifest.package_id == PACKAGE_ID
    assert set(manifest.capabilities) == set(VISION_SCENE_OPERATIONS)
    registry = build_vision_scene_registry()
    assert set(VISION_SCENE_OPERATIONS) <= set(registry.list_operations())


def test_manifest_is_an_explicit_unsigned_placeholder() -> None:
    manifest = load_manifest(MANIFEST)
    assert manifest.signature_is_placeholder is True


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


@pytest.mark.parametrize("operation_id", VISION_SCENE_OPERATIONS)
def test_missing_kernel_has_a_structured_error_code(operation_id: str) -> None:
    assert error_code_of(VisionKernelRequiredError("x")) == CODE_REQUIRES_VISION_KERNEL
    handler = build_vision_scene_registry().get_spec(operation_id).handler
    with pytest.raises(VisionKernelRequiredError) as excinfo:
        handler(None, None)  # type: ignore[arg-type]
    assert error_code_of(excinfo.value) == CODE_REQUIRES_VISION_KERNEL


def test_concurrent_registration_is_atomic_and_idempotent() -> None:
    base = build_wave1_registry()
    workers = 8
    barrier = threading.Barrier(workers)
    errors: list[BaseException] = []

    def _worker() -> None:
        barrier.wait()
        try:
            register_vision_scene_operations(base)
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    for operation_id in VISION_SCENE_OPERATIONS:
        assert operation_id in base.list_operations()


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


class _DuplicateRaceRegistry:
    """Duck-typed registry that forces the duplicate-``ValueError`` branch."""

    def __init__(self, *, present: bool) -> None:
        self._present = present

    def get_spec(self, operation_id: str) -> None:
        raise UnknownOperationError(operation_id)

    def register_operation(self, _domain: str, _name: str, _spec: object) -> None:
        raise ValueError("duplicate operation")

    def list_operations(self) -> list[str]:
        return (
            ["scene.detect_shot_boundaries", "scene.find_subject_moment", "scene.track_object"]
            if self._present
            else []
        )


def test_registration_treats_a_concurrent_duplicate_as_idempotent() -> None:
    register_vision_scene_operations(_DuplicateRaceRegistry(present=True))


def test_registration_reraises_a_real_value_error() -> None:
    with pytest.raises(ValueError):
        register_vision_scene_operations(_DuplicateRaceRegistry(present=False))
