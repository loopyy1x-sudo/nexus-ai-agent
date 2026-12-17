"""Tests for the ``nexus.vision.portrait`` pack (catalogue T19 background_blur).

These exercise real code paths: the registrar, the typed input model, and the
fail-closed delegate handler (no mocks). The operation is L1 (registered,
domain-ready); it refuses honestly at execution because no vision kernel is
composed — which is exactly the contract this pack declares.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from nexus_ai_agent.creative.packs.manifest import load_manifest
from nexus_ai_agent.creative.packs.runtime import COMPOSITION_BY_PACKAGE_ID
from nexus_ai_agent.creative.packs.vision_portrait import (
    OPERATION_BACKGROUND_BLUR,
    PACKAGE_ID,
    VISION_PORTRAIT_OPERATIONS,
    BackgroundBlurInput,
)
from nexus_ai_agent.creative.packs.vision_portrait.operations import (
    CODE_REQUIRES_VISION_KERNEL,
    build_vision_portrait_registry,
    register_vision_portrait_operations,
)
from nexus_ai_agent.creative.studio.capabilities import build_wave1_registry
from nexus_ai_agent.creative.studio.discovery import error_code_of
from nexus_ai_agent.creative.studio.models import (
    CommandValidationError,
    UnknownOperationError,
    VisionKernelRequiredError,
)

PACKS_DIR = Path(__file__).parents[2] / "src" / "nexus_ai_agent" / "creative" / "packs"
MANIFEST = PACKS_DIR / "vision_portrait" / "pack.manifest.json"


def test_pack_is_composed_and_manifest_capabilities_equal_pack_operations() -> None:
    assert COMPOSITION_BY_PACKAGE_ID[PACKAGE_ID].directory == "vision_portrait"
    manifest = load_manifest(MANIFEST)
    assert manifest.package_id == PACKAGE_ID
    # Exact equality (not a subset): an omitted capability is a failure, and an
    # advertised-but-unregistered capability is a failure.
    assert set(manifest.capabilities) == set(VISION_PORTRAIT_OPERATIONS)
    registry = build_vision_portrait_registry()
    assert set(VISION_PORTRAIT_OPERATIONS) <= set(registry.list_operations())


def test_manifest_is_an_explicit_unsigned_placeholder() -> None:
    # The manifest carries no real Ed25519 signature; it must be recognisable as a
    # documented placeholder (builtin packs are not external-installable).
    manifest = load_manifest(MANIFEST)
    assert manifest.signature_is_placeholder is True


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


def test_missing_kernel_has_a_structured_error_code() -> None:
    # Callers must NOT parse the message: ``error_code_of`` exposes the code.
    assert error_code_of(VisionKernelRequiredError("x")) == CODE_REQUIRES_VISION_KERNEL
    handler = build_vision_portrait_registry().get_spec(OPERATION_BACKGROUND_BLUR).handler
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
            register_vision_portrait_operations(base)
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert OPERATION_BACKGROUND_BLUR in base.list_operations()


def test_input_model_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        BackgroundBlurInput(clip_id="c", subject_mask_id="m", unexpected=1)  # type: ignore[call-arg]


class _DuplicateRaceRegistry:
    """Duck-typed registry that forces the duplicate-``ValueError`` branch."""

    def __init__(self, *, present: bool) -> None:
        self._present = present

    def get_spec(self, operation_id: str) -> None:
        raise UnknownOperationError(operation_id)

    def register_operation(self, _domain: str, _name: str, _spec: object) -> None:
        raise ValueError("duplicate operation")

    def list_operations(self) -> list[str]:
        return ["portrait.background_blur"] if self._present else []


def test_registration_treats_a_concurrent_duplicate_as_idempotent() -> None:
    # ``ValueError`` is benign only when the id is now present (race won elsewhere).
    register_vision_portrait_operations(_DuplicateRaceRegistry(present=True))


def test_registration_reraises_a_real_value_error() -> None:
    # A ``ValueError`` that leaves the id absent is a real failure and must escape.
    with pytest.raises(ValueError):
        register_vision_portrait_operations(_DuplicateRaceRegistry(present=False))
